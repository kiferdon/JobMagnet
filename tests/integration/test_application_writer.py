"""Writer-owned persistence, source pinning and fenced restart recovery."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from uuid import uuid4

from job_watcher.application_writer.artifacts import ArtifactStore, private_directory, private_write
from job_watcher.application_writer.experience import load_experience
from job_watcher.application_writer.processor import WriterProcessor
from job_watcher.application_writer.repository import (
    claim_generation,
    save_inference,
    defer_generation,
)
from job_watcher.application_writer.templates import TemplateRegistration, register_template
from job_watcher.config_writer import WriterSettings
from job_watcher.contracts.applications import (
    ApplicationContext,
    DraftRequest,
    source_content_reference,
    DraftCompleted,
)
from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.semantic import ApiVacancyContent
from job_watcher.infrastructure.jobs import LeaseLost
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings
from tests.unit.test_resume_inputs import SOURCE, INVENTORY

NOW = datetime(2026, 10, 28, 8, tzinfo=UTC)


class ApplicationWriterTests(ServiceCase):
    def reviewed_draft(self, conn):
        from tests.unit.test_tailoring import tailored_answer

        self.seed(conn)
        claim = claim_generation(conn, self.settings, NOW)
        save_inference(
            conn, claim, tailored_answer(), {"input_tokens": 20, "output_tokens": 10}, NOW
        )
        return claim

    def test_validation_is_checkpointed_charged_and_reused_after_restart(self):
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
        )

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            grant = reserve_validation(conn, claim, NOW)
            self.assertIsNotNone(grant["token"])
            save_validation(
                conn,
                claim,
                {"findings": []},
                {"input_tokens": 30, "output_tokens": 5},
                NOW,
                invocation_token=grant["token"],
            )
            defer_generation(conn, claim, "compiler_unavailable", NOW)
            resumed = claim_generation(conn, self.settings, NOW + timedelta(minutes=20))
            cached = reserve_validation(conn, resumed, NOW + timedelta(minutes=20))
            self.assertIsNone(cached["token"])
            self.assertEqual(cached["report"], {"findings": []})
            self.assertEqual(
                conn.execute(
                    "SELECT count(*),sum(input_tokens) FROM inference_attempts"
                ).fetchone(),
                (2, 50),
            )

    def test_review_reservation_extends_lease_and_stale_review_is_fenced(self):
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
        )

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            grant = reserve_validation(conn, claim, NOW)
            later = NOW + timedelta(seconds=601)
            self.assertIsNone(claim_generation(conn, self.settings, later))
            save_validation(
                conn,
                claim,
                {"findings": []},
                {"input_tokens": 30, "output_tokens": 5},
                later,
                invocation_token=grant["token"],
            )
            conn.execute("UPDATE draft_jobs SET lease_until=%s", (later,))
            self.assertIsNotNone(
                claim_generation(conn, self.settings, later + timedelta(seconds=1))
            )
            with self.assertRaises(LeaseLost):
                save_validation(
                    conn,
                    claim,
                    {"findings": []},
                    {},
                    later + timedelta(seconds=1),
                    invocation_token=grant["token"],
                )

    def test_layout_repair_renews_lease_after_long_review(self):
        from job_watcher.application_writer.repository import reserve_repair
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
        )
        from tests.unit.test_tailoring import tailored_answer

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            grant = reserve_validation(conn, claim, NOW)
            save_validation(
                conn,
                claim,
                {"findings": []},
                {},
                NOW + timedelta(seconds=600),
                invocation_token=grant["token"],
            )
            repair = reserve_repair(conn, claim, NOW + timedelta(seconds=660))
            save_inference(
                conn,
                claim,
                tailored_answer(changes=["Shortened"]),
                {},
                NOW + timedelta(seconds=840),
                invocation_token=repair["token"],
            )
            self.assertIsNone(conn.execute("SELECT validation FROM draft_jobs").fetchone()[0])

    def test_correction_invalidates_approval_and_counts_across_restart(self):
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
            reserve_correction,
        )
        from tests.unit.test_tailoring import tailored_answer

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            report = {
                "findings": [
                    {"binding_id": "summary", "fact_ids": ["cpp"], "message": "Correct this claim."}
                ]
            }
            for number in range(3):
                grant = reserve_validation(conn, claim, NOW)
                save_validation(
                    conn,
                    claim,
                    report,
                    {"input_tokens": 30, "output_tokens": 5},
                    NOW,
                    invocation_token=grant["token"],
                )
                correction = reserve_correction(conn, claim, NOW)
                self.assertIsNotNone(correction["token"])
                save_inference(
                    conn,
                    claim,
                    tailored_answer(changes=[str(number)]),
                    {"input_tokens": 20, "output_tokens": 10},
                    NOW,
                    invocation_token=correction["token"],
                )
                self.assertIsNone(conn.execute("SELECT validation FROM draft_jobs").fetchone()[0])
            defer_generation(conn, claim, "compiler_unavailable", NOW)
            resumed = claim_generation(conn, self.settings, NOW + timedelta(minutes=20))
            grant = reserve_validation(conn, resumed, NOW + timedelta(minutes=20))
            save_validation(
                conn,
                resumed,
                report,
                {},
                NOW + timedelta(minutes=20),
                invocation_token=grant["token"],
            )
            self.assertEqual(
                reserve_correction(conn, resumed, NOW + timedelta(minutes=20))["error_code"],
                "writer_validation_failed",
            )

    def test_review_budget_pause_does_not_consume_an_attempt_or_lose_draft(self):
        from job_watcher.application_writer.validation_repository import reserve_validation

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            limited = claim.model_copy(
                update={"options": claim.options.model_copy(update={"daily_request_limit": 1})}
            )
            self.assertEqual(
                reserve_validation(conn, limited, NOW)["error_code"], "writer_daily_budget"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM inference_attempts").fetchone()[0], 1
            )

    def test_oversized_review_input_pauses_without_reserving_an_inference(self):
        from job_watcher.application_writer.validation_repository import reserve_validation

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            limited = claim.model_copy(
                update={"options": claim.options.model_copy(update={"max_input_characters": 1000})}
            )
            self.assertEqual(
                reserve_validation(conn, limited, NOW)["error_code"], "writer_input_too_large"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM inference_attempts").fetchone()[0], 1
            )

    def test_uncertain_or_invalid_corrections_cannot_exceed_round_limit(self):
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
            reserve_correction,
        )

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            review = reserve_validation(conn, claim, NOW)
            save_validation(
                conn,
                claim,
                {
                    "findings": [
                        {
                            "binding_id": "summary",
                            "fact_ids": [],
                            "message": "Remove unsupported claim.",
                        }
                    ]
                },
                {},
                NOW,
                invocation_token=review["token"],
            )
            for _ in range(3):
                self.assertIsNotNone(reserve_correction(conn, claim, NOW)["token"])
            self.assertEqual(
                reserve_correction(conn, claim, NOW)["error_code"], "writer_validation_failed"
            )

    def test_correction_login_failure_refunds_round_without_losing_review(self):
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
            reserve_correction,
        )

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            review = reserve_validation(conn, claim, NOW)
            save_validation(
                conn,
                claim,
                {
                    "findings": [
                        {
                            "binding_id": "summary",
                            "fact_ids": [],
                            "message": "Remove unsupported claim.",
                        }
                    ]
                },
                {},
                NOW,
                invocation_token=review["token"],
            )
            grant = reserve_correction(conn, claim, NOW)
            self.assertEqual(
                conn.execute("SELECT correction_count FROM draft_jobs").fetchone()[0], 1
            )
            defer_generation(
                conn, claim, "codex_chatgpt_login_required", NOW, invocation_token=grant["token"]
            )
            self.assertEqual(
                conn.execute("SELECT correction_count FROM draft_jobs").fetchone()[0], 0
            )

    def test_completed_draft_requires_approval_for_exact_current_content(self):
        from job_watcher.application_writer.repository import complete_generation

        with self.role_connection("application_writer") as conn:
            claim = self.reviewed_draft(conn)
            store = ArtifactStore(self.root / "objects")
            artifacts = [
                store.put("123456", self.request.job_id, kind, b"test", filename=name)
                for kind, name in [("pdf", "resume.pdf"), ("latex", "resume.zip")]
            ]
            result = DraftCompleted(
                owner_id="123456",
                session_id=self.request.session_id,
                job_id=self.request.job_id,
                revision=1,
                state_version=1,
                artifacts=artifacts,
            )
            with self.assertRaisesRegex(ValueError, "validation"):
                complete_generation(conn, claim, result, NOW)

    def test_disabled_daily_caps_allow_generation_and_repair_after_large_usage(self):
        from job_watcher.application_writer.repository import reserve_repair

        options = self.settings.config.writer.model_copy(
            update={"daily_request_limit": None, "daily_token_budget": None}
        )
        settings = self.settings.model_copy(
            update={"config": self.settings.config.model_copy(update={"writer": options})}
        )
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            conn.execute(
                "INSERT INTO inference_attempts(token,job_id,started_at,reserved_tokens) SELECT md5(n::text)::uuid,%s,%s,2000000 FROM generate_series(1,60) n",
                (self.request.job_id, NOW),
            )
            claim = claim_generation(conn, settings, NOW)
            self.assertIsNotNone(claim)
            self.assertIsNone(claim_generation(conn, settings, NOW))
            save_inference(
                conn, claim, {"blocks": []}, {"input_tokens": 20, "output_tokens": 10}, NOW
            )
            self.assertIsNotNone(reserve_repair(conn, claim, NOW)["token"])
            self.assertEqual(
                reserve_repair(conn, claim, NOW)["error_code"], "writer_repair_exhausted"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM inference_attempts").fetchone()[0], 62
            )

    def test_repair_is_reserved_once_and_charged_separately(self):
        from job_watcher.application_writer.repository import reserve_repair

        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            claim = claim_generation(conn, self.settings, NOW)
            save_inference(
                conn, claim, {"blocks": []}, {"input_tokens": 20, "output_tokens": 10}, NOW
            )
            grant = reserve_repair(conn, claim, NOW)
            self.assertIsNotNone(grant["token"])
            self.assertEqual(
                reserve_repair(conn, claim, NOW)["error_code"], "writer_repair_exhausted"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM inference_attempts").fetchone()[0], 2
            )
            save_inference(
                conn,
                claim,
                {"blocks": ["repair"]},
                {"input_tokens": 30, "output_tokens": 15},
                NOW,
                invocation_token=grant["token"],
            )
            self.assertEqual(
                conn.execute("SELECT sum(input_tokens) FROM inference_attempts").fetchone()[0], 50
            )

    def test_login_failure_does_not_exhaust_attempt_or_model_request_budget(self):
        options = self.settings.config.writer.model_copy(
            update={"max_attempts": 1, "daily_request_limit": 1}
        )
        settings = self.settings.model_copy(
            update={"config": self.settings.config.model_copy(update={"writer": options})}
        )
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            claim = claim_generation(conn, settings, NOW)
            defer_generation(conn, claim, "codex_chatgpt_login_required", NOW)
            self.assertEqual(conn.execute("SELECT attempt_count FROM draft_jobs").fetchone()[0], 0)
            self.assertIsNotNone(claim_generation(conn, settings, NOW + timedelta(hours=1)))

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        facts = self.root / "experience.md"
        private_write(facts, INVENTORY.encode())
        bundle = private_directory(self.root / "incoming")
        private_write(bundle / "main.tex", SOURCE.encode())
        store = ArtifactStore(self.root / "objects")
        template = register_template(
            bundle,
            TemplateRegistration(
                template_id="cpp-en",
                version=1,
                owner_id="123456",
                market="international",
                language="en",
            ),
            store,
        )
        templates = private_directory(self.root / "templates" / "cpp-en")
        private_write(templates / "1.json", template.model_dump_json().encode())
        options = WriterSettings(
            enabled=True,
            experience_file=facts,
            template_directory=self.root / "templates",
            artifact_directory=store.root,
        )
        self.settings = make_live_settings(
            self,
            "application_writer",
            sources=[],
            profiles=[],
            writer=options.model_dump(mode="json"),
        )
        self.processor = WriterProcessor(self.settings)
        self.context = ApplicationContext(
            vacancy_id=uuid4(),
            vacancy_version=1,
            content=source_content_reference("A C++ systems vacancy", "https://hirify.me/jobs/42"),
            fetched_at=NOW,
        )
        self.request = DraftRequest(
            owner_id="123456",
            session_id=uuid4(),
            job_id=uuid4(),
            revision=1,
            context=self.context,
            template_id="cpp-en",
            template_version=1,
            language="en",
        )

    def event(self, payload):
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=payload,
        )

    def seed(self, conn):
        self.processor.handle(conn, self.event(self.request), NOW)
        self.processor.handle(conn, self.event(self.context), NOW)
        self.processor.handle(
            conn,
            self.event(
                ApiVacancyContent(
                    application_url=self.context.content.canonical_url,
                    text="A C++ systems vacancy",
                    fetched_at=NOW,
                )
            ),
            NOW,
        )

    def test_duplicate_requests_pin_one_job_and_confirmed_facts_only(self):
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            self.processor.handle(conn, self.event(self.request), NOW)
            claim = claim_generation(conn, self.settings, NOW)
            self.assertEqual(claim.request.job_id, self.request.job_id)
            self.assertEqual([f.fact_id for f in claim.experience.facts], ["cpp"])
            self.assertEqual(conn.execute("SELECT count(*) FROM draft_jobs").fetchone()[0], 1)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))

    def test_expired_worker_cannot_overwrite_recovered_inference(self):
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            old = claim_generation(conn, self.settings, NOW)
            later = NOW + timedelta(seconds=601)
            new = claim_generation(conn, self.settings, later)
            self.assertNotEqual(old.token, new.token)
            with self.assertRaises(LeaseLost):
                save_inference(conn, old, {"blocks": []}, {}, later)
            save_inference(conn, new, {"blocks": []}, {"input_tokens": 20}, later)
            defer_generation(conn, new, "compiler_unavailable", later)
            resumed = claim_generation(conn, self.settings, later + timedelta(seconds=120))
            self.assertEqual(resumed.inference, {"blocks": []})
            self.assertEqual(
                resumed.experience.sha256, load_experience(self.root / "experience.md").sha256
            )

    def test_request_waits_for_exact_manifest_and_content(self):
        with self.role_connection("application_writer") as conn:
            self.processor.handle(conn, self.event(self.request), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.processor.handle(conn, self.event(self.context), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.processor.handle(
                conn,
                self.event(
                    ApiVacancyContent(
                        application_url=self.context.content.canonical_url,
                        text="Different revision",
                        fetched_at=NOW,
                    )
                ),
                NOW,
            )
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.processor.handle(
                conn,
                self.event(
                    ApiVacancyContent(
                        application_url=self.context.content.canonical_url,
                        text="A C++ systems vacancy",
                        fetched_at=NOW,
                    )
                ),
                NOW,
            )
            self.assertIsNotNone(claim_generation(conn, self.settings, NOW))

    def test_exhausted_crash_recovery_publishes_error_queue_event(self):
        options = self.settings.config.writer.model_copy(update={"max_attempts": 1})
        settings = self.settings.model_copy(
            update={"config": self.settings.config.model_copy(update={"writer": options})}
        )
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            self.assertIsNotNone(claim_generation(conn, settings, NOW))
            self.assertIsNone(claim_generation(conn, settings, NOW + timedelta(seconds=601)))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='processing.failed'"
                ).fetchone()[0],
                1,
            )

    def test_revision_preserves_parent_facts_and_previous_artifacts(self):
        from job_watcher.application_writer.repository import complete_generation
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
        )
        from tests.unit.test_tailoring import tailored_answer

        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            first = claim_generation(conn, self.settings, NOW)
            previous = tailored_answer(changes=["previous revision"])
            save_inference(conn, first, previous, {"input_tokens": 10, "output_tokens": 5}, NOW)
            grant = reserve_validation(conn, first, NOW)
            save_validation(
                conn,
                first,
                {"findings": []},
                {"input_tokens": 20, "output_tokens": 5},
                NOW,
                invocation_token=grant["token"],
            )
            store = ArtifactStore(self.root / "objects")
            artifacts = [
                store.put("123456", self.request.job_id, kind, data, filename=name)
                for kind, data, name in [
                    ("pdf", b"%PDF-test", "resume.pdf"),
                    ("latex", b"zip-test", "resume.zip"),
                ]
            ]
            result = DraftCompleted(
                owner_id="123456",
                session_id=self.request.session_id,
                job_id=self.request.job_id,
                revision=1,
                state_version=1,
                artifacts=artifacts,
            )
            complete_generation(conn, first, result, NOW)
            (self.root / "experience.md").write_text(
                INVENTORY.replace("C++ development with multithreading.", "A newly edited fact.")
            )
            revision = self.request.model_copy(
                update={"job_id": uuid4(), "parent_job_id": self.request.job_id, "revision": 2}
            )
            self.processor.handle(conn, self.event(revision), NOW + timedelta(seconds=1))
            second = claim_generation(conn, self.settings, NOW + timedelta(seconds=1))
            self.assertEqual(second.experience.sha256, first.experience.sha256)
            self.assertEqual(second.previous_inference, previous)
            self.assertIsNone(second.inference)
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM draft_jobs WHERE job_id=%s", (first.request.job_id,)
                ).fetchone()[0],
                "ready",
            )

    def test_explicit_updated_inputs_revision_reloads_facts_and_supersedes_waiting_parent(self):
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            first = claim_generation(conn, self.settings, NOW)
            save_inference(
                conn,
                first,
                {"blocks": [], "needs_information": ["Confirm new experience"]},
                {"input_tokens": 10, "output_tokens": 5},
                NOW,
            )
            defer_generation(conn, first, "writer_needs_information", NOW)
            (self.root / "experience.md").write_text(
                INVENTORY.replace("C++ development with multithreading.", "New confirmed detail.")
            )
            revision = self.request.model_copy(
                update={
                    "job_id": uuid4(),
                    "parent_job_id": self.request.job_id,
                    "revision": 2,
                    "refresh_inputs": True,
                }
            )
            self.processor.handle(conn, self.event(revision), NOW)
            second = claim_generation(conn, self.settings, NOW)
            self.assertNotEqual(second.experience.sha256, first.experience.sha256)
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM draft_jobs WHERE job_id=%s", (first.request.job_id,)
                ).fetchone()[0],
                "superseded",
            )
            self.assertIsNone(second.inference)

    def test_retry_keeps_generation_settings_pinned_after_config_change(self):
        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            first = claim_generation(conn, self.settings, NOW)
            defer_generation(conn, first, "codex_request_failed", NOW)
            changed = self.settings.model_copy(
                update={
                    "config": self.settings.config.model_copy(
                        update={
                            "writer": self.settings.config.writer.model_copy(
                                update={"model": "changed-model", "reasoning": "high"}
                            )
                        }
                    )
                }
            )
            retry = claim_generation(conn, changed, NOW + timedelta(minutes=20))
            self.assertEqual(retry.options.model, first.options.model)
            self.assertEqual(retry.options.reasoning, first.options.reasoning)

    def test_revision_waits_when_parent_is_reclaimed_before_request_ingestion(self):
        from job_watcher.infrastructure.jobs import JobFailure

        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            first = claim_generation(conn, self.settings, NOW)
            defer_generation(conn, first, "codex_quota", NOW)
            revision = self.request.model_copy(
                update={"job_id": uuid4(), "revision": 2, "parent_job_id": self.request.job_id}
            )
            later = NOW + timedelta(hours=2)
            reclaimed = claim_generation(conn, self.settings, later)
            self.assertIsNotNone(reclaimed)
            with self.assertRaises(JobFailure) as caught:
                self.processor.handle(conn, self.event(revision), later)
            self.assertTrue(caught.exception.defer)
            self.assertFalse(caught.exception.terminal)
            defer_generation(conn, reclaimed, "codex_quota", later)
            self.processor.handle(conn, self.event(revision), later)
            self.assertEqual(
                claim_generation(conn, self.settings, later).request.job_id, revision.job_id
            )

    def test_chat_answer_revision_uses_confirmed_evidence_and_preserves_original_inventory(self):
        from job_watcher.contracts.applications import OwnerAnswer, DraftRequestV2
        from job_watcher.contracts.events import EventEnvelopeV2, encode_event, decode_event

        with self.role_connection("application_writer") as conn:
            self.seed(conn)
            first = claim_generation(conn, self.settings, NOW)
            save_inference(
                conn,
                first,
                {"blocks": [], "needs_information": ["Which C++ standard can you confirm?"]},
                {"input_tokens": 10, "output_tokens": 5},
                NOW,
            )
            defer_generation(conn, first, "writer_needs_information", NOW)
            original = (self.root / "experience.md").read_bytes()
            answer = OwnerAnswer(
                answer_id=uuid4(),
                question_job_id=self.request.job_id,
                questions=["Which C++ standard can you confirm?"],
                text="I use C++20 professionally.",
                confirmed=True,
                recorded_at=NOW,
            )
            revision = DraftRequestV2(
                **{
                    **self.request.model_dump(),
                    "job_id": uuid4(),
                    "parent_job_id": self.request.job_id,
                    "revision": 2,
                },
                owner_answers=[answer],
            )
            envelope = EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=revision.job_id,
                payload=revision,
            )
            self.processor.handle(
                conn, decode_event(encode_event(envelope), "application.draft.requested"), NOW
            )
            second = claim_generation(conn, self.settings, NOW)
            self.assertEqual(second.request.owner_answers[0].text, answer.text)
            self.assertTrue(
                any(
                    f.text == answer.text and f.status == "confirmed"
                    for f in second.experience.facts
                )
            )
            self.assertEqual((self.root / "experience.md").read_bytes(), original)
            self.assertNotEqual(second.experience.sha256, first.experience.sha256)
            self.assertIn("owner_answers", second.model_dump(mode="json")["request"])

    def test_custom_owner_result_and_context_admit_v4_after_reordered_delivery(self):
        from job_watcher.contracts.applications import (
            ApplicationContextV2,
            ContentReferenceV2,
            DraftRequestV4,
        )
        from job_watcher.contracts.content import CustomDescriptionResult, VacancyContent
        from datetime import timedelta

        content = VacancyContent(
            origin="original_page",
            key="https://example.com/jobs/42",
            text="Complete C++ vacancy",
            fetched_at=NOW,
        )
        context = ApplicationContextV2(
            vacancy_id=uuid4(),
            vacancy_version=1,
            content=ContentReferenceV2(
                origin="original_page", canonical_url=content.key, sha256=content.content_sha256
            ),
            fetched_at=NOW,
        )
        request = DraftRequestV4(
            **{**self.request.model_dump(), "request_version": 4, "context": context}
        )
        result = CustomDescriptionResult(
            request_id=uuid4(),
            owner_id=self.settings.config.owner_id,
            target_url=content.key,
            outcome="fetched",
            content=content,
        )
        with self.role_connection("application_writer") as conn:
            self.processor.handle(conn, self.event(request), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.processor.handle(conn, self.event(result), NOW)
            conn.execute("UPDATE draft_jobs SET next_attempt_at=%s", (NOW,))
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.processor.handle(conn, self.event(context), NOW)
            conn.execute("UPDATE draft_jobs SET next_attempt_at=%s", (NOW,))
            claim = claim_generation(conn, self.settings, NOW + timedelta(seconds=1))
            self.assertIsNotNone(claim)
            self.assertEqual(claim.request.context.content.sha256, content.content_sha256)

    def test_custom_v1_discovery_listing_cannot_install_writer_source_content(self):
        from job_watcher.contracts.content import CustomDescriptionResult

        listing = CustomDescriptionResult(
            request_id=uuid4(),
            owner_id=self.settings.config.owner_id,
            target_url="https://www.linkedin.com/feed/update/urn:li:activity:123",
            outcome="listing",
            links=["https://careers.example.test/jobs/42"],
        )
        with self.role_connection("application_writer") as conn:
            self.processor.handle(conn, self.event(listing), NOW)
            self.processor.handle(conn, self.event(listing), NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM source_contents").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM draft_jobs").fetchone()[0], 0)
