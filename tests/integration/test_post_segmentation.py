"""Real owning-schema checks for bounded structural triage and stale-result fences."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.contracts.live import PublicationV2
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings
from job_watcher.matcher.post_segmentation import (
    queue_segmentation,
    segmentation_ready,
    claim_segmentation,
    complete_segmentation,
    segmentation_for,
)

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)
TEXT = "Role A: C++\nRole B: Python"
DECISION = {
    "classification": "multiple",
    "spans": [{"start": 0, "end": 12}, {"start": 12, "end": len(TEXT)}],
}


class PostSegmentationDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.config = make_live_settings(self, "matcher", codex={"enabled": True}).config

    def publication(self, **changes):
        return PublicationV2.model_validate_json(
            json.dumps(live_publication_data(text=TEXT, application_url=None, **changes))
        )

    def options(self, **changes):
        return self.config.model_copy(
            update={"codex": self.config.codex.model_copy(update=changes)}
        )

    def test_queue_is_idempotent_and_decision_is_revision_pinned(self):
        with self.role_connection("matcher") as conn:
            publication = self.publication()
            self.assertTrue(queue_segmentation(conn, publication, NOW))
            self.assertFalse(queue_segmentation(conn, publication, NOW))
            self.assertIsNone(segmentation_for(conn, publication))
            self.assertTrue(segmentation_ready(conn, self.config, NOW))
            claim = claim_segmentation(conn, self.config, NOW)
            self.assertEqual(claim["kind"], "post_triage")
            self.assertEqual(claim["triage"]["text"], TEXT)
            self.assertEqual(claim["options"]["model"], self.config.codex.model)
            result = complete_segmentation(
                conn,
                self.config,
                claim["token"],
                DECISION,
                {"input_tokens": 30, "output_tokens": 10},
                NOW,
            )
            self.assertEqual(result["completed"], 1)
            self.assertEqual(result["publication"], publication)
            self.assertEqual(result["decision"], DECISION)
            self.assertEqual(segmentation_for(conn, publication), DECISION)
            self.assertFalse(segmentation_ready(conn, self.config, NOW))
            self.assertFalse(queue_segmentation(conn, publication, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM post_triage_jobs").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT purpose,usage_known FROM codex_batches").fetchone(),
                ("post_triage", True),
            )

    def test_same_revision_with_changed_content_conflicts(self):
        with self.role_connection("matcher") as conn:
            queue_segmentation(conn, self.publication(), NOW)
            with self.assertRaisesRegex(ValueError, "post_triage_revision_conflict"):
                queue_segmentation(
                    conn, self.publication(candidate_urls=["https://jobs.example/job"]), NOW
                )

    def test_edited_source_supersedes_inflight_and_old_results_cannot_revive_it(self):
        with self.role_connection("matcher") as conn:
            old = self.publication()
            queue_segmentation(conn, old, NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            revised = self.publication(source_revision=2)
            queue_segmentation(conn, revised, NOW)
            self.assertFalse(queue_segmentation(conn, old, NOW))
            stale = complete_segmentation(conn, self.config, claim["token"], DECISION, {}, NOW)
            self.assertEqual(stale["completed"], 0)
            self.assertIsNone(stale["publication"])
            self.assertIsNone(segmentation_for(conn, old))
            current = claim_segmentation(conn, self.config, NOW)
            self.assertEqual(current["triage"]["source_revision"], 2)
            complete_segmentation(conn, self.config, current["token"], DECISION, {}, NOW)
            self.assertEqual(segmentation_for(conn, revised), DECISION)
            self.assertIsNone(segmentation_for(conn, old))

    def test_daily_budget_and_shared_rate_gate_wait_without_spending(self):
        with self.role_connection("matcher") as conn:
            queue_segmentation(conn, self.publication(), NOW)
            conn.execute(
                "UPDATE codex_state SET next_attempt_at=%s WHERE singleton",
                (NOW + timedelta(hours=1),),
            )
            self.assertFalse(segmentation_ready(conn, self.config, NOW))
            self.assertIsNone(claim_segmentation(conn, self.config, NOW))
            conn.execute("UPDATE codex_state SET next_attempt_at=NULL WHERE singleton")
            conn.execute(
                "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens) VALUES(%s,%s,1,%s)",
                (uuid4(), NOW, self.config.codex.daily_token_budget),
            )
            self.assertFalse(segmentation_ready(conn, self.config, NOW))
            self.assertIsNone(claim_segmentation(conn, self.config, NOW))
            self.assertEqual(
                conn.execute("SELECT state,attempts FROM post_triage_jobs").fetchone(),
                ("pending", 0),
            )
            self.assertIsNotNone(claim_segmentation(conn, self.config, NOW + timedelta(days=1)))

    def test_unknown_usage_retains_reservation_and_duplicate_completion_cannot_rewrite_usage(self):
        with self.role_connection("matcher") as conn:
            p = self.publication()
            queue_segmentation(conn, p, NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            complete_segmentation(
                conn, self.config, claim["token"], DECISION, {"input_tokens": 1}, NOW
            )
            row = conn.execute(
                "SELECT reserved_tokens,input_tokens,usage_known FROM codex_batches"
            ).fetchone()
            self.assertGreater(row[0], 1)
            self.assertEqual(row[1:], (1, False))
            config = self.options(daily_token_budget=row[0] + 1)
            queue_segmentation(conn, self.publication(external_id="102"), NOW)
            self.assertFalse(segmentation_ready(conn, config, NOW))
            self.assertIsNone(claim_segmentation(conn, config, NOW))
            complete_segmentation(
                conn,
                self.config,
                claim["token"],
                DECISION,
                {"input_tokens": 0, "output_tokens": 0},
                NOW,
            )
            self.assertEqual(
                conn.execute("SELECT input_tokens,usage_known FROM codex_batches").fetchone(),
                (1, False),
            )

    def test_input_and_absolute_reservation_limits_have_explicit_uncertain_outcomes(self):
        for options, text, code in [
            ({"max_input_characters": 1000}, "x" * 4000, "post_triage_input_too_large"),
            ({"daily_token_budget": 1000}, TEXT, "post_triage_reservation_too_large"),
        ]:
            with self.subTest(code=code), self.role_connection("matcher") as conn:
                publication = self.publication(external_id=code).model_copy(
                    update={"text": text, "content_hash": None}
                )
                publication = PublicationV2.model_validate_json(publication.model_dump_json())
                config = self.options(**options)
                queue_segmentation(conn, publication, NOW)
                self.assertTrue(segmentation_ready(conn, config, NOW))
                self.assertIsNone(claim_segmentation(conn, config, NOW))
                decision = segmentation_for(conn, publication)
                self.assertEqual(decision["classification"], "uncertain")
                self.assertEqual(decision["error_code"], code)
                self.assertEqual(decision["spans"], [])
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 0
                )

    def test_invalid_spans_retry_then_exhaust_without_one_job_fallback(self):
        config = self.options(max_attempts=2)
        with self.role_connection("matcher") as conn:
            p = self.publication()
            queue_segmentation(conn, p, NOW)
            claim = claim_segmentation(conn, config, NOW)
            bad = {"classification": "multiple", "spans": [{"start": 0, "end": 12}]}
            first = complete_segmentation(conn, config, claim["token"], bad, {}, NOW)
            self.assertEqual(first["retried"], 1)
            self.assertFalse(segmentation_ready(conn, config, NOW))
            later = NOW + timedelta(minutes=1)
            claim = claim_segmentation(conn, config, later)
            result = complete_segmentation(conn, config, claim["token"], bad, {}, later)
            self.assertEqual(result["decision"]["error_code"], "post_triage_attempts_exhausted")
            self.assertEqual(segmentation_for(conn, p)["classification"], "uncertain")
            self.assertEqual(
                conn.execute("SELECT state,attempts FROM post_triage_jobs").fetchone(),
                ("failed", 2),
            )

    def test_expired_lease_is_reclaimed_and_old_token_cannot_complete(self):
        with self.role_connection("matcher") as conn:
            p = self.publication()
            queue_segmentation(conn, p, NOW)
            first = claim_segmentation(conn, self.config, NOW)
            later = NOW + timedelta(seconds=self.config.codex.lease_seconds + 1)
            second = claim_segmentation(conn, self.config, later)
            self.assertNotEqual(first["token"], second["token"])
            self.assertEqual(
                complete_segmentation(conn, self.config, first["token"], DECISION, {}, later)[
                    "completed"
                ],
                0,
            )
            self.assertEqual(
                complete_segmentation(conn, self.config, second["token"], DECISION, {}, later)[
                    "completed"
                ],
                1,
            )

    def test_expired_last_lease_becomes_named_uncertain_state(self):
        config = self.options(max_attempts=1)
        with self.role_connection("matcher") as conn:
            p = self.publication()
            queue_segmentation(conn, p, NOW)
            claim_segmentation(conn, config, NOW)
            later = NOW + timedelta(seconds=config.codex.lease_seconds + 1)
            self.assertTrue(segmentation_ready(conn, config, later))
            self.assertIsNone(claim_segmentation(conn, config, later))
            self.assertEqual(segmentation_for(conn, p)["error_code"], "post_triage_lease_exhausted")

    def test_quota_defers_without_spending_retry_and_preserves_later_shared_gate(self):
        with self.role_connection("matcher") as conn:
            queue_segmentation(conn, self.publication(), NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            gate = NOW + timedelta(hours=2)
            conn.execute("UPDATE codex_state SET next_attempt_at=%s WHERE singleton", (gate,))
            complete_segmentation(
                conn, self.config, claim["token"], None, {}, NOW, error="codex_quota"
            )
            self.assertEqual(
                conn.execute("SELECT state,attempts FROM post_triage_jobs").fetchone(),
                ("pending", 0),
            )
            self.assertEqual(
                conn.execute("SELECT next_attempt_at FROM codex_state").fetchone()[0], gate
            )
            self.assertFalse(segmentation_ready(conn, self.config, NOW + timedelta(hours=1)))
            self.assertIsNotNone(claim_segmentation(conn, self.config, gate))

    def test_uncertain_result_is_stored_without_retry_or_generated_single_job(self):
        with self.role_connection("matcher") as conn:
            p = self.publication()
            queue_segmentation(conn, p, NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            result = complete_segmentation(
                conn,
                self.config,
                claim["token"],
                {"classification": "uncertain", "spans": []},
                {},
                NOW,
            )
            self.assertEqual(result["completed"], 1)
            self.assertEqual(result["decision"], {"classification": "uncertain", "spans": []})
            self.assertEqual(
                conn.execute("SELECT state FROM post_triage_jobs").fetchone()[0], "uncertain"
            )
            self.assertIsNone(claim_segmentation(conn, self.config, NOW))

    def test_disabled_and_draining_do_not_claim_or_spend(self):
        with self.role_connection("matcher") as conn:
            queue_segmentation(conn, self.publication(), NOW)
            disabled = self.options(enabled=False)
            self.assertFalse(segmentation_ready(conn, disabled, NOW))
            self.assertIsNone(claim_segmentation(conn, disabled, NOW))
            conn.execute(
                "UPDATE runtime_control SET drain_operation=%s WHERE singleton", (uuid4(),)
            )
            self.assertFalse(segmentation_ready(conn, self.config, NOW))
            self.assertIsNone(claim_segmentation(conn, self.config, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 0)

    def test_readiness_does_not_lock_jobs_away_from_the_claiming_worker(self):
        with self.role_connection("matcher") as observer:
            queue_segmentation(observer, self.publication(), NOW)
            observer.commit()
            self.assertTrue(segmentation_ready(observer, self.config, NOW))
            with self.role_connection("matcher") as worker:
                worker.execute("SET LOCAL lock_timeout='200ms'")
                self.assertIsNotNone(claim_segmentation(worker, self.config, NOW))

    def test_known_usage_releases_reservation_but_daily_request_cap_still_applies(self):
        with self.role_connection("matcher") as conn:
            queue_segmentation(conn, self.publication(), NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            complete_segmentation(
                conn,
                self.config,
                claim["token"],
                DECISION,
                {"input_tokens": 1, "output_tokens": 1},
                NOW,
            )
            reserve = conn.execute("SELECT reserved_tokens FROM codex_batches").fetchone()[0]
            queue_segmentation(conn, self.publication(external_id="102"), NOW)
            self.assertTrue(
                segmentation_ready(conn, self.options(daily_token_budget=reserve + 2), NOW)
            )
            self.assertFalse(segmentation_ready(conn, self.options(daily_batch_limit=1), NOW))
            self.assertIsNone(claim_segmentation(conn, self.options(daily_batch_limit=1), NOW))

    def test_same_message_number_in_independent_sources_has_independent_result(self):
        with self.role_connection("matcher") as conn:
            first = self.publication()
            second = self.publication(source_id="second-source")
            queue_segmentation(conn, first, NOW)
            queue_segmentation(conn, second, NOW)
            claim = claim_segmentation(conn, self.config, NOW)
            result = complete_segmentation(conn, self.config, claim["token"], DECISION, {}, NOW)
            finished = result["publication"]
            waiting = second if finished.source_id == first.source_id else first
            self.assertEqual(segmentation_for(conn, finished), DECISION)
            self.assertIsNone(segmentation_for(conn, waiting))
            self.assertIsNotNone(claim_segmentation(conn, self.config, NOW))
