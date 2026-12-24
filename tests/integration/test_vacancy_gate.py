from datetime import timedelta
from uuid import uuid4

from job_watcher.contracts.content import DescriptionResult, PublicationReference
from job_watcher.contracts.events import EventEnvelope
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration import test_opportunities as opportunities
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = opportunities.NOW
FULL = opportunities.FULL


class VacancyGateTests(ServiceCase):
    post = opportunities.OpportunitiesDatabaseTests.post

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self,
            "matcher",
            content={"enabled": True},
            codex={"enabled": True},
        ).config
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    def fail_retrieval(self, conn, pub, code, status=404):
        raw = conn.execute(
            "SELECT request_id,target_url,payload->'publication' FROM description_requests "
            "WHERE source_id=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1",
            (pub.source_id, pub.external_id),
        ).fetchone()
        result = DescriptionResult(
            request_id=raw[0],
            publication=PublicationReference.model_validate(raw[2]),
            target_url=raw[1],
            outcome="failed",
            error_code=code,
            http_status=status,
        )
        self.processor.handle(
            conn,
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            ),
        )

    def processing(self, conn, pub=None):
        return conn.execute(
            "SELECT p.state,p.reason FROM vacancy_processing p JOIN observations o USING(vacancy_id) "
            "WHERE %s::text IS NULL OR o.external_id=%s LIMIT 1",
            (pub and pub.external_id, pub and pub.external_id),
        ).fetchone()

    def live_jobs(self, conn, pub=None):
        return conn.execute(
            "SELECT count(*) FROM codex_jobs j WHERE state IN ('pending','waiting_content') "
            "AND (%s::text IS NULL OR EXISTS(SELECT 1 FROM observations o "
            "WHERE o.vacancy_id=j.vacancy_id AND o.external_id=%s))",
            (pub and pub.external_id, pub and pub.external_id),
        ).fetchone()[0]

    def test_confirmed_removal_skips_post_fallback_and_automatic_evaluation(self):
        with self.role_connection("matcher") as conn:
            for number, code in enumerate(["hirify_not_found", "job_archived", "not_found"]):
                with self.subTest(code=code):
                    pub = self.post(
                        conn,
                        text=FULL + f" Ref {code}.",
                        external_id=str(200 + number),
                        application_url=f"https://careers.example.test/jobs/{200 + number}",
                    )
                    self.fail_retrieval(conn, pub, code)
                    self.assertEqual(
                        self.processing(conn, pub), ("locally_filtered", "vacancy_unavailable")
                    )
                    self.assertEqual(self.live_jobs(conn, pub), 0)
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM vacancy_descriptions WHERE quality='post_fallback'"
                ).fetchone()
            )
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM outbox WHERE routing_key='vacancy.processing.changed'"
                ).fetchone()
            )

    def test_blocked_access_still_falls_back_to_the_post(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.fail_retrieval(conn, pub, "access_denied", status=403)
            self.assertNotEqual((self.processing(conn) or ("ready",))[0], "locally_filtered")
            self.assertEqual(self.live_jobs(conn), 1)

    def test_old_post_is_neither_retrieved_nor_evaluated(self):
        old = (NOW - timedelta(days=22)).isoformat()
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL, published_at=old, discovered_at=old)
            self.assertEqual(self.processing(conn), ("locally_filtered", "vacancy_stale"))
            self.assertEqual(self.live_jobs(conn), 0)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 0
            )

    def test_vacancy_ageing_in_the_queue_is_withdrawn_and_a_newer_post_restores_it(self):
        from job_watcher.matcher.semantic_repository import sync_jobs

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=None)
            self.assertEqual(self.live_jobs(conn), 1)
            sync_jobs(conn, self.config, NOW + timedelta(days=30))
            self.assertEqual(self.processing(conn), ("locally_filtered", "vacancy_stale"))
            self.assertEqual(self.live_jobs(conn), 0)
            # A newer post date for the vacancy makes it current again.
            fresh = (NOW + timedelta(days=29)).isoformat()
            self.post(
                conn,
                text=FULL,
                application_url=None,
                source_revision=pub.source_revision + 1,
                published_at=fresh,
                discovered_at=fresh,
            )
            sync_jobs(conn, self.config, NOW + timedelta(days=30))
            self.assertNotEqual(self.processing(conn)[0], "locally_filtered")
            self.assertEqual(self.live_jobs(conn), 1)

    def test_claim_reconciliation_visits_one_bounded_page_and_rearms_after_a_pass(self):
        from unittest.mock import patch

        from job_watcher.matcher import semantic_repository
        from job_watcher.matcher.semantic_repository import sync_jobs

        with self.role_connection("matcher") as conn:
            for number in range(2):
                self.post(
                    conn,
                    text=FULL + f" Ref {number}.",
                    external_id=str(300 + number),
                    publication_url=f"https://t.me/example/{300 + number}",
                    application_url=None,
                )
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 2)
            self.assertEqual(self.live_jobs(conn), 2)
            conn.execute("UPDATE owner_preference_recheck SET pending=false,after_id=NULL")
            later = NOW + timedelta(days=30)
            with patch.object(semantic_repository, "RECHECK_PAGE", 1):
                sync_jobs(conn, self.config, later)
                self.assertEqual(self.live_jobs(conn), 1)
                sync_jobs(conn, self.config, later)
                self.assertEqual(self.live_jobs(conn), 0)
                sync_jobs(conn, self.config, later)  # empty page ends the pass
                self.assertFalse(
                    conn.execute("SELECT pending FROM owner_preference_recheck").fetchone()[0]
                )
                sync_jobs(conn, self.config, later)  # the next claim starts a new pass
                self.assertTrue(
                    conn.execute("SELECT pending FROM owner_preference_recheck").fetchone()[0]
                )

    def test_owner_reprocessing_bypasses_the_gate_until_the_publication_changes(self):
        from job_watcher.matcher.admission_repository import reprocess_publication
        from job_watcher.matcher.semantic_repository import sync_jobs

        old = (NOW - timedelta(days=40)).isoformat()
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=None, published_at=old)
            self.assertEqual(self.live_jobs(conn), 0)
            reprocess_publication(
                conn, self.config, pub.source_id, pub.external_id, pub.source_revision, NOW
            )
            sync_jobs(conn, self.config, NOW)
            self.assertNotEqual(self.processing(conn)[0], "locally_filtered")
            self.assertEqual(self.live_jobs(conn), 1)

    def test_disabled_limits_keep_old_and_removed_vacancies(self):
        old = (NOW - timedelta(days=60)).isoformat()
        self.config = self.config.model_copy(
            update={
                "admission": self.config.admission.model_copy(
                    update={"max_vacancy_age_days": None, "exclude_unavailable": False}
                )
            }
        )
        self.processor.admission = self.config.admission
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, published_at=old)
            self.fail_retrieval(conn, pub, "hirify_not_found")
            self.assertNotEqual((self.processing(conn) or ("ready",))[0], "locally_filtered")
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM vacancy_descriptions WHERE quality='post_fallback'"
                ).fetchone()
            )
