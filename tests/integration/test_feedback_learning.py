"""Rules are revision-fenced, budgeted and scoped to their owner's profiles."""

from datetime import timedelta
from uuid import uuid4
from tests.integration.support import ServiceCase
from tests.integration import test_semantic as semantic_helpers
from tests.integration.test_semantic import NOW
from job_watcher.contracts.applications import VacancyFeedback, FeedbackProfile
from tests.live_helpers import make_live_settings


class FeedbackLearningDatabaseTests(ServiceCase):
    seed = semantic_helpers.SemanticDatabaseTests.seed

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config

    def feedback(self, **changes):
        value = VacancyFeedback(
            feedback_id=uuid4(),
            owner_id=self.config.owner_id,
            vacancy_id=uuid4(),
            vacancy_version=1,
            profile_versions=[
                FeedbackProfile(profile_id=self.config.profiles[0].id, profile_version=1)
            ],
            text="Exclude mandatory on-site jobs, but remote is a preference.",
            revision=1,
            recorded_at=NOW,
        )
        return value.model_copy(update=changes)

    def learned(self):
        return {
            "status": "learned",
            "question": None,
            "rules": [
                {
                    "mode": "hard",
                    "condition": "Exclude mandatory on-site work",
                    "profile_ids": [self.config.profiles[0].id],
                },
                {
                    "mode": "soft",
                    "condition": "Prefer remote work",
                    "profile_ids": [self.config.profiles[0].id],
                },
            ],
        }

    def test_held_drain_blocks_feedback_claim_without_attempt_or_budget_writes(self):
        from job_watcher.infrastructure.runtime_control import set_drain
        from job_watcher.matcher.feedback_learning import accept_feedback, claim_interpretation

        with self.role_connection("matcher") as conn:
            feedback = self.feedback()
            accept_feedback(conn, feedback, self.config, NOW)
            set_drain(conn, {"operation_id": str(uuid4()), "enabled": True}, NOW)
            self.assertIsNone(claim_interpretation(conn, self.config, NOW))
            self.assertEqual(
                conn.execute(
                    "SELECT state,attempts,lease_token,lease_until FROM feedback_inputs"
                ).fetchone(),
                ("pending", 0, None, None),
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 0)

    def test_matcher_drain_counts_feedback_and_triage_leases_until_they_finish(self):
        import json
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.infrastructure.runtime_control import drain_status, set_drain
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
        )
        from job_watcher.matcher.post_segmentation import (
            queue_segmentation,
            claim_segmentation,
            complete_segmentation,
        )
        from tests.live_helpers import live_publication_data

        text = "Role A: C++\nRole B: Python"
        publication = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    text=text,
                    application_url=None,
                )
            )
        )
        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(), self.config, NOW)
            feedback = claim_interpretation(conn, self.config, NOW)
            queue_segmentation(conn, publication, NOW)
            triage = claim_segmentation(conn, self.config, NOW)
            self.assertIsNotNone(feedback)
            self.assertIsNotNone(triage)
            set_drain(conn, {"operation_id": str(uuid4()), "enabled": True}, NOW)
            self.assertEqual(drain_status(conn, "matcher", now=NOW), {"active": 2})
            complete_interpretation(conn, self.config, feedback["token"], self.learned(), {}, NOW)
            self.assertEqual(drain_status(conn, "matcher", now=NOW), {"active": 1})
            complete_segmentation(
                conn,
                self.config,
                triage["token"],
                {
                    "classification": "multiple",
                    "spans": [{"start": 0, "end": 12}, {"start": 12, "end": len(text)}],
                },
                {},
                NOW,
            )
            self.assertEqual(drain_status(conn, "matcher", now=NOW), {"active": 0})

    def test_expired_feedback_and_triage_do_not_block_held_drain_or_restart_work(self):
        import json
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.infrastructure.runtime_control import drain_status, set_drain
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
        )
        from job_watcher.matcher.post_segmentation import (
            queue_segmentation,
            claim_segmentation,
            complete_segmentation,
        )
        from tests.live_helpers import live_publication_data

        publication = PublicationV2.model_validate_json(json.dumps(live_publication_data()))
        expired_at = NOW + timedelta(seconds=self.config.codex.lease_seconds)
        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(), self.config, NOW)
            feedback = claim_interpretation(conn, self.config, NOW)
            queue_segmentation(conn, publication, NOW)
            triage = claim_segmentation(conn, self.config, NOW)
            set_drain(conn, {"operation_id": str(uuid4()), "enabled": True}, expired_at)
            reservations = conn.execute(
                "SELECT count(*),sum(reserved_tokens) FROM codex_batches"
            ).fetchone()
            self.assertEqual(drain_status(conn, "matcher", now=expired_at), {"active": 0})
            self.assertIsNone(claim_interpretation(conn, self.config, expired_at))
            self.assertIsNone(claim_segmentation(conn, self.config, expired_at))
            for table in ("feedback_inputs", "post_triage_jobs"):
                self.assertEqual(
                    conn.execute(f"SELECT state,attempts FROM {table}").fetchone(),
                    ("processing", 1),
                )
            self.assertEqual(
                conn.execute("SELECT count(*),sum(reserved_tokens) FROM codex_batches").fetchone(),
                reservations,
            )
            self.assertEqual(
                complete_interpretation(
                    conn, self.config, feedback["token"], self.learned(), {}, expired_at
                ),
                {"completed": 0},
            )
            result = complete_segmentation(
                conn,
                self.config,
                triage["token"],
                {
                    "classification": "single",
                    "spans": [{"start": 0, "end": len(publication.text)}],
                },
                {},
                expired_at,
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM feedback_rules").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT decision FROM post_triage_jobs").fetchone()[0])

    def test_disabled_daily_caps_admit_feedback_after_large_usage(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            learning_ready,
        )

        config = self.config.model_copy(
            update={
                "codex": self.config.codex.model_copy(
                    update={"daily_batch_limit": None, "daily_token_budget": None}
                )
            }
        )
        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(), config, NOW)
            conn.execute(
                "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens) SELECT md5(n::text)::uuid,%s,1,2000000 FROM generate_series(1,60) n",
                (NOW,),
            )
            self.assertTrue(learning_ready(conn, config, NOW))
            claim = claim_interpretation(conn, config, NOW)
            self.assertEqual(claim["kind"], "feedback")
            self.assertEqual(
                conn.execute("SELECT state FROM feedback_inputs").fetchone()[0], "processing"
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 61)

    def test_learning_uses_existing_budget_and_rules_are_reversible(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
            active_rules,
        )

        with self.role_connection("matcher") as conn:
            feedback = self.feedback()
            accept_feedback(conn, feedback, self.config, NOW)
            claim = claim_interpretation(conn, self.config, NOW)
            self.assertEqual(claim["kind"], "feedback")
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 1)
            complete_interpretation(
                conn, self.config, claim["token"], self.learned(), {"input_tokens": 50}, NOW
            )
            rules = active_rules(conn, self.config.profiles)
            self.assertEqual({r["mode"] for r in rules}, {"hard", "soft"})
            accept_feedback(
                conn,
                feedback.model_copy(update={"revision": 2, "withdrawn": True}),
                self.config,
                NOW,
            )
            self.assertEqual(active_rules(conn, self.config.profiles), [])

    def test_edit_or_withdrawal_during_interpretation_cannot_reinstall_stale_rules(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
            active_rules,
        )

        with self.role_connection("matcher") as conn:
            feedback = self.feedback()
            accept_feedback(conn, feedback, self.config, NOW)
            claim = claim_interpretation(conn, self.config, NOW)
            accept_feedback(
                conn,
                feedback.model_copy(update={"revision": 2, "withdrawn": True}),
                self.config,
                NOW,
            )
            result = complete_interpretation(
                conn, self.config, claim["token"], self.learned(), {}, NOW
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(active_rules(conn, self.config.profiles), [])

    def test_finished_vacancies_are_not_mass_requeued_but_new_jobs_pin_current_rules(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
        )
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch, sync_jobs
        from tests.unit.test_semantic import answer

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(minutes=11))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                NOW + timedelta(minutes=11),
            )
            feedback = self.feedback()
            accept_feedback(conn, feedback, self.config, NOW + timedelta(minutes=12))
            learning = claim_interpretation(conn, self.config, NOW + timedelta(minutes=12))
            complete_interpretation(
                conn,
                self.config,
                learning["token"],
                self.learned(),
                {},
                NOW + timedelta(minutes=12),
            )
            sync_jobs(conn, self.config, NOW + timedelta(minutes=13))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                0,
            )
            self.seed(conn, 2, text="C++ role. Mandatory on-site work.")
            new = claim_batch(conn, self.config, NOW + timedelta(minutes=20))
            self.assertEqual(len(new["items"][0]["feedback_rules"]), 2)

    def test_budget_prevents_interpretation_and_ambiguous_feedback_publishes_clarification(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            complete_interpretation,
            active_rules,
        )

        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(text="Not for me"), self.config, NOW)
            conn.execute(
                "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens) VALUES(%s,%s,1,%s)",
                (uuid4(), NOW, self.config.codex.daily_token_budget),
            )
            self.assertIsNone(claim_interpretation(conn, self.config, NOW))
            later = NOW + timedelta(days=1)
            claim = claim_interpretation(conn, self.config, later)
            complete_interpretation(
                conn,
                self.config,
                claim["token"],
                {
                    "status": "clarification",
                    "rules": [],
                    "question": "What should exclude similar jobs?",
                },
                {},
                later,
            )
            self.assertEqual(active_rules(conn, self.config.profiles), [])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.feedback.interpreted'"
                ).fetchone()[0],
                1,
            )

    def test_clarification_is_owner_bound_and_answer_revises_feedback_then_removes_prompt(self):
        from tests.integration.test_interaction_cleanup import InteractionCleanupTests
        from job_watcher.telegram_bot.feedback_text import save_free_feedback
        from job_watcher.telegram_bot.feedback_learning import accept_learning_result
        from job_watcher.contracts.feedback_learning import FeedbackInterpreted
        from job_watcher.telegram_bot.api import BotUpdate
        from job_watcher.telegram_bot.control import persist_bot_update

        config = InteractionCleanupTests.prepare(self).config
        with self.role_connection("telegram_bot") as conn:
            # Reuse the exact bot fixture helpers without inheriting their tests.
            for name in ["setup_selection", "callback", "accept"]:
                setattr(
                    self, name, getattr(InteractionCleanupTests, name).__get__(self, type(self))
                )
            session = InteractionCleanupTests.seed_session(self, conn, config)
            saved = save_free_feedback(conn, config, session["evaluation"], "Not for me", NOW)
            result = FeedbackInterpreted(
                feedback_id=saved.feedback_id,
                owner_id=config.owner_id,
                revision=1,
                status="clarification",
                rules=[],
                question="Which condition should exclude similar jobs?",
                recorded_at=NOW,
            )
            self.assertTrue(accept_learning_result(conn, result, config, NOW))
            self.assertFalse(accept_learning_result(conn, result, config, NOW))
            prompt = conn.execute(
                "SELECT part_id FROM preparation_prompts WHERE kind='learning_question'"
            ).fetchone()[0]
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=801 WHERE part_id=%s",
                (prompt,),
            )
            reply = BotUpdate(
                update_id=90,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                reply_to_message_id=801,
                text="Exclude mandatory on-site roles in all my profiles.",
            )
            self.assertTrue(persist_bot_update(conn, reply, config, NOW))
            latest = conn.execute("SELECT payload FROM vacancy_feedback").fetchone()[0]
            self.assertEqual(latest["revision"], 2)
            self.assertEqual(latest["text"], reply.text)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (prompt,)
                ).fetchone()[0]
            )
            self.assertFalse(accept_learning_result(conn, result, config, NOW))

    def test_new_feedback_fences_an_already_running_evaluation_and_other_owner_is_ignored(self):
        from job_watcher.matcher.feedback_learning import accept_feedback
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from tests.unit.test_semantic import answer

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            later = NOW + timedelta(minutes=11)
            batch = claim_batch(conn, self.config, later)
            self.assertFalse(
                accept_feedback(conn, self.feedback(owner_id="another-owner"), self.config, later)
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM feedback_inputs").fetchone()[0], 0)
            accept_feedback(conn, self.feedback(), self.config, later)
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                later,
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_cache").fetchone()[0], 0)

    def test_feedback_events_pass_scoped_inbox_and_runtime_owner_validation(self):
        from job_watcher.contracts.events import EventEnvelopeV2, encode_event, decode_event
        from job_watcher.infrastructure.inbox import persist_input
        from job_watcher.infrastructure.runtime import make_handler

        settings = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        )
        feedback = self.feedback()
        event = EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=NOW,
            correlation_id=feedback.feedback_id,
            payload=feedback,
        )
        with self.role_connection("matcher") as conn:
            wire = encode_event(event)
            persist_input(conn, "matcher", "vacancy.match-feedback.recorded", wire)
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 0)
            make_handler(settings)(conn, decode_event(wire, "vacancy.match-feedback.recorded"))
            self.assertEqual(conn.execute("SELECT count(*) FROM feedback_inputs").fetchone()[0], 1)

    def test_cached_baseline_cannot_install_while_new_feedback_is_uninterpreted(self):
        from job_watcher.matcher.feedback_learning import accept_feedback
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from tests.unit.test_semantic import answer

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            later = NOW + timedelta(minutes=11)
            batch = claim_batch(conn, self.config, later)
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                later,
            )
            accept_feedback(conn, self.feedback(), self.config, later)
            self.seed(conn, 2)  # identical source text has a valid old cache entry
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                1,
            )

    def test_permanently_oversized_interpretation_is_visible_and_does_not_block_matching(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            pending_learning,
        )
        from job_watcher.matcher.semantic_repository import matcher_ready

        config = self.config.model_copy(
            update={"codex": self.config.codex.model_copy(update={"max_input_characters": 1000})}
        )
        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(text="x" * 4000), config, NOW)
            self.assertFalse(matcher_ready(conn, config, NOW))
            self.assertIsNone(claim_interpretation(conn, config, NOW))
            self.assertFalse(pending_learning(conn))
            row = conn.execute("SELECT state,last_error_code FROM feedback_inputs").fetchone()
            self.assertEqual(row, ("failed", "feedback_input_too_large"))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.feedback.interpreted'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 0)

    def test_reservation_larger_than_entire_daily_budget_is_an_actionable_failure(self):
        from job_watcher.matcher.feedback_learning import (
            accept_feedback,
            claim_interpretation,
            pending_learning,
        )
        from job_watcher.matcher.semantic_repository import matcher_ready

        config = self.config.model_copy(
            update={"codex": self.config.codex.model_copy(update={"daily_token_budget": 1000})}
        )
        with self.role_connection("matcher") as conn:
            accept_feedback(conn, self.feedback(), config, NOW)
            self.assertFalse(matcher_ready(conn, config, NOW))
            self.assertIsNone(claim_interpretation(conn, config, NOW))
            self.assertFalse(pending_learning(conn))
            self.assertEqual(
                conn.execute("SELECT state,last_error_code FROM feedback_inputs").fetchone(),
                ("failed", "feedback_reservation_too_large"),
            )

    def test_capacity_failure_is_shown_as_actionable_owner_feedback_status(self):
        from tests.integration.test_interaction_cleanup import InteractionCleanupTests
        from job_watcher.telegram_bot.feedback_text import save_free_feedback
        from job_watcher.telegram_bot.feedback_learning import accept_learning_result
        from job_watcher.contracts.feedback_learning import FeedbackInterpreted

        config = InteractionCleanupTests.prepare(self).config
        with self.role_connection("telegram_bot") as conn:
            for name in ["setup_selection", "callback", "accept"]:
                setattr(
                    self, name, getattr(InteractionCleanupTests, name).__get__(self, type(self))
                )
            session = InteractionCleanupTests.seed_session(self, conn, config)
            saved = save_free_feedback(
                conn, config, session["evaluation"], "Exclude mandatory onsite work.", NOW
            )
            result = FeedbackInterpreted(
                feedback_id=saved.feedback_id,
                owner_id=config.owner_id,
                revision=1,
                recorded_at=NOW,
                status="needs_capacity",
                rules=[],
                question=None,
                message="Saved, but the local matching allowance cannot fit interpretation. No new exclusion was added.",
                error_code="feedback_input_too_large",
            )
            self.assertTrue(accept_learning_result(conn, result, config, NOW))
            part = conn.execute(
                "SELECT body,reply_markup FROM outbound_parts WHERE preparation_role='confirmation'"
            ).fetchone()
            self.assertIn("No new exclusion", part[0])
            self.assertEqual(part[1]["inline_keyboard"][0][0]["text"], "Edit feedback")
