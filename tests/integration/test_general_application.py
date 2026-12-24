"""Synthetic general-origin bot/writer path, pinned bodies and restart fences."""

import json
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.application_writer.repository import claim_generation
from job_watcher.contracts.applications import (
    ApplicationContextV2,
    ContentReferenceV2,
    DraftRequestV4,
)
from job_watcher.contracts.content import PublicationReference, VacancyContent
from job_watcher.contracts.events import (
    EventEnvelopeV2,
    EventEnvelopeV3,
    EventEnvelopeV4,
    decode_event,
    encode_event,
)
from job_watcher.infrastructure.jobs import JobFailure
from job_watcher.telegram_bot.application_events import store_application_event
from tests.integration.support import ServiceCase
from tests.integration.test_application_writer import NOW
from tests.integration import test_preparation as preparation_helpers

TEXT = "Synthetic C++ games role"


def body(origin="telegram_post", revision=1, text=TEXT, **updates):
    source = PublicationReference(
        source_id="allowed",
        external_id="101",
        source_revision=revision,
        content_hash=sha256(f"post {revision}".encode()).hexdigest(),
    )
    values = dict(
        origin=origin,
        key="telegram:allowed:101"
        if origin == "telegram_post"
        else "https://careers.example.org/jobs/42",
        text=text,
        fetched_at=NOW,
        source=source,
        quality="complete",
    )
    values.update(updates)
    return VacancyContent(**values)


def context(content, **updates):
    values = dict(
        vacancy_id=uuid4(),
        vacancy_version=1,
        fetched_at=content.fetched_at,
        content=ContentReferenceV2(
            origin=content.origin,
            canonical_url=content.key,
            sha256=content.content_sha256,
            source=content.source,
            quality=content.quality,
        ),
    )
    values.update(updates)
    return ApplicationContextV2(**values)


def event(payload):
    version = (
        4
        if isinstance(payload, DraftRequestV4)
        else 3
        if isinstance(payload, VacancyContent)
        else 2
    )
    envelope = {2: EventEnvelopeV2, 3: EventEnvelopeV3, 4: EventEnvelopeV4}[version]
    return envelope(
        event_id=uuid4(),
        schema_version=version,
        occurred_at=NOW,
        correlation_id=uuid4(),
        payload=payload,
    )


class GeneralWriterTests(ServiceCase):
    def setUp(self):
        super().setUp()
        # Reuse synthetic private assets without inheriting the legacy test suite.
        # The asset fixture below is local and performs no database setup itself.
        import tempfile
        from pathlib import Path
        from job_watcher.application_writer.artifacts import (
            ArtifactStore,
            private_directory,
            private_write,
        )
        from job_watcher.application_writer.templates import TemplateRegistration, register_template
        from job_watcher.config_writer import WriterSettings
        from job_watcher.application_writer.processor import WriterProcessor
        from tests.live_helpers import make_live_settings
        from tests.unit.test_resume_inputs import SOURCE, INVENTORY

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        facts = root / "experience.md"
        private_write(facts, INVENTORY.encode())
        bundle = private_directory(root / "incoming")
        private_write(bundle / "main.tex", SOURCE.encode())
        store = ArtifactStore(root / "objects")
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
        templates = private_directory(root / "templates" / "cpp-en")
        private_write(templates / "1.json", template.model_dump_json().encode())
        options = WriterSettings(
            enabled=True,
            experience_file=facts,
            template_directory=root / "templates",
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

    def seed_general(self, conn, content=None):
        content = content or body()
        ctx = context(content)
        draft = DraftRequestV4(
            owner_id="123456",
            session_id=uuid4(),
            job_id=uuid4(),
            revision=1,
            context=ctx,
            template_id="cpp-en",
            template_version=1,
            language="en",
            request_version=4,
        )
        for payload, route in [
            (draft, "application.draft.requested"),
            (ctx, "vacancy.application-context.ready"),
            (content, "vacancy.content.ready"),
        ]:
            self.processor.handle(conn, decode_event(encode_event(event(payload)), route), NOW)
        return content, ctx, draft

    def test_body_context_request_claim_and_restart_preserve_general_provenance(self):
        with self.role_connection("application_writer") as conn:
            content, ctx, draft = self.seed_general(conn)
            self.processor.handle(conn, event(draft), NOW)
            claim = claim_generation(conn, self.settings, NOW)
            self.assertIs(type(claim.request), DraftRequestV4)
            self.assertEqual(claim.text, TEXT)
            self.assertEqual(claim.request.context, ctx)
            self.assertEqual([f.fact_id for f in claim.experience.facts], ["cpp"])
            self.assertEqual(conn.execute("SELECT count(*) FROM draft_jobs").fetchone()[0], 1)
            conn.execute("UPDATE draft_jobs SET lease_until=%s", (NOW,))
        with self.role_connection("application_writer") as conn:
            resumed = claim_generation(conn, self.settings, NOW + timedelta(seconds=1))
            self.assertEqual(resumed.request, draft)
            self.assertEqual(resumed.text, content.text)

    def test_original_page_claim_keeps_web_origin(self):
        with self.role_connection("application_writer") as conn:
            self.seed_general(conn, body("original_page"))
            claim = claim_generation(conn, self.settings, NOW)
            self.assertEqual(claim.request.context.content.origin, "original_page")
            self.assertEqual(
                claim.request.context.content.canonical_url, "https://careers.example.org/jobs/42"
            )

    def test_new_source_revision_makes_queued_old_context_stale(self):
        with self.role_connection("application_writer") as conn:
            self.seed_general(conn)
            self.processor.handle(conn, event(body(revision=2, text="Updated source role")), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT state,error_code FROM draft_jobs").fetchone(),
                ("failed", "application_content_stale"),
            )

    def test_wrong_source_reference_cannot_borrow_matching_text(self):
        with self.role_connection("application_writer") as conn:
            content = body("original_page")
            _, ctx, draft = self.seed_general(conn, content)
            wrong = ctx.content.source.model_copy(update={"source_id": "another"})
            altered_ctx = ctx.model_copy(
                update={"content": ctx.content.model_copy(update={"source": wrong})}
            )
            altered = draft.model_copy(update={"context": altered_ctx})
            conn.execute(
                "UPDATE application_contexts SET payload=%s",
                (Jsonb(altered_ctx.model_dump(mode="json")),),
            )
            conn.execute(
                "UPDATE draft_jobs SET request=%s", (Jsonb(altered.model_dump(mode="json")),)
            )
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT state,phase FROM draft_jobs").fetchone(),
                ("waiting_content", "waiting_information"),
            )

    def test_partial_body_with_identical_text_does_not_authorize_complete_context(self):
        with self.role_connection("application_writer") as conn:
            content = body(quality="fragment")
            complete = content.model_copy(update={"quality": "complete"})
            _, ctx, draft = self.seed_general(conn, complete)
            # Isolate actual stored partial evidence under an otherwise complete request.
            conn.execute("DELETE FROM source_content_provenance")
            self.processor.handle(conn, event(content), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT state,error_code FROM draft_jobs").fetchone(),
                ("failed", "application_content_incomplete"),
            )

    def test_tampered_stored_text_fails_hash_before_claim(self):
        with self.role_connection("application_writer") as conn:
            self.seed_general(conn)
            conn.execute("UPDATE source_contents SET text_body='Tampered text'")
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT state,error_code FROM draft_jobs").fetchone(),
                ("failed", "application_content_hash_mismatch"),
            )

    def test_newer_vacancy_context_refuses_old_general_request(self):
        with self.role_connection("application_writer") as conn:
            _, ctx, _ = self.seed_general(conn)
            self.processor.handle(conn, event(ctx.model_copy(update={"vacancy_version": 2})), NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT error_code FROM draft_jobs").fetchone()[0],
                "application_context_stale",
            )

    def test_review_removed_vacancy_invalidates_queued_general_draft(self):
        from job_watcher.contracts.filtering import ProcessingDecision
        from job_watcher.contracts.events import EventEnvelope
        from job_watcher.infrastructure.inbox import persist_input

        with self.role_connection("application_writer") as conn:
            _, ctx, _ = self.seed_general(conn)
            decision = ProcessingDecision(
                vacancy_id=ctx.vacancy_id,
                sequence=1,
                through_version=ctx.vacancy_version,
                invalidated_through=ctx.vacancy_version,
                state="locally_filtered",
                reason="all_publications_filtered",
                decided_at=NOW,
            )
            change = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=decision,
            )
            persist_input(
                conn, "application_writer", "vacancy.processing.changed", encode_event(change)
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 0)
            self.processor.handle(conn, change, NOW)
            self.assertIsNone(claim_generation(conn, self.settings, NOW))
            self.assertEqual(
                conn.execute("SELECT error_code FROM draft_jobs").fetchone()[0],
                "application_context_stale",
            )

    def test_review_general_provenance_survives_writer_backup_and_isolated_restore(self):
        import tempfile
        from pathlib import Path
        from job_watcher.application_writer.backup import backup_writer, restore_writer

        with self.role_connection("application_writer") as conn:
            _, _, draft = self.seed_general(conn)
        with tempfile.TemporaryDirectory() as name:
            backup = Path(name) / "backup"
            backup_writer(self.settings.database, self.settings.config.writer, backup)
            self.assertIn(
                "source_content_provenance",
                json.loads((backup / "database.json").read_text())["tables"],
            )
            with self.role_connection("application_writer") as conn:
                for table in [
                    "inference_attempts",
                    "draft_jobs",
                    "application_contexts",
                    "source_content_provenance",
                    "vacancy_processing_fences",
                    "source_contents",
                    "jobs",
                    "outbox",
                    "quarantine",
                ]:
                    conn.execute("DELETE FROM " + table)
            restore_writer(self.settings.database, backup, Path(name) / "restored")
            with self.role_connection("application_writer") as conn:
                claim = claim_generation(conn, self.settings, NOW)
                self.assertIsNotNone(claim)
                self.assertEqual(claim.request.job_id, draft.job_id)

    def test_review_invalidation_fences_an_already_claimed_generation(self):
        from job_watcher.contracts.filtering import ProcessingDecision
        from job_watcher.contracts.events import EventEnvelope
        from job_watcher.application_writer.repository import renew_generation
        from job_watcher.infrastructure.jobs import LeaseLost

        with self.role_connection("application_writer") as conn:
            _, ctx, _ = self.seed_general(conn)
            claim = claim_generation(conn, self.settings, NOW)
            self.assertIsNotNone(claim)
            decision = ProcessingDecision(
                vacancy_id=ctx.vacancy_id,
                sequence=2,
                through_version=ctx.vacancy_version,
                invalidated_through=ctx.vacancy_version,
                state="locally_filtered",
                reason="all_publications_filtered",
                decided_at=NOW,
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=decision,
                ),
                NOW,
            )
            with self.assertRaises(LeaseLost):
                renew_generation(conn, claim, NOW)

    def test_review_processing_fence_below_current_version_keeps_valid_generation(self):
        from job_watcher.contracts.filtering import ProcessingDecision
        from job_watcher.contracts.events import EventEnvelope

        with self.role_connection("application_writer") as conn:
            _, ctx, _ = self.seed_general(conn)
            decision = ProcessingDecision(
                vacancy_id=ctx.vacancy_id,
                sequence=2,
                through_version=ctx.vacancy_version,
                invalidated_through=0,
                state="ready",
                reason="independent_source_remains",
                decided_at=NOW,
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=decision,
                ),
                NOW,
            )
            self.assertIsNotNone(claim_generation(conn, self.settings, NOW))


class GeneralBotTests(ServiceCase):
    prepare = preparation_helpers.PreparationTests.prepare
    accept = preparation_helpers.PreparationTests.accept
    callback = preparation_helpers.PreparationTests.callback
    setup_selection = preparation_helpers.PreparationTests.setup_selection

    def test_bot_keeps_context_v2_and_emits_v4_request_without_downgrade(self):
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.preparation_repository import request_draft

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, _, token = self.setup_selection(conn, config)
            conn.execute("DELETE FROM application_contexts")
            ctx = context(body(), vacancy_id=value.vacancy_id)
            self.assertTrue(store_application_event(conn, event(ctx), config))
            persist_bot_update(conn, self.callback(token), config, NOW)
            session = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
            conn.execute(
                "UPDATE preparation_sessions SET template_id='cpp-en',template_version=4,language='en',disclosure_version=1"
            )
            draft = request_draft(conn, session, config, NOW)
            self.assertIs(type(draft), DraftRequestV4)
            self.assertEqual(draft.context, ctx)
            self.assertEqual(draft.request_version, 4)
            row = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='application.draft.requested'"
            ).fetchone()
            restored = decode_event(bytes(row[0]), "application.draft.requested")
            self.assertEqual(restored.schema_version, 4)
            self.assertEqual(restored.payload, draft)
            self.assertEqual(request_draft(conn, session, config, NOW), draft)

    def test_bot_rejects_conflicting_general_context(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            ctx = context(body())
            store_application_event(conn, event(ctx), config)
            changed = ctx.model_copy(
                update={"content": ctx.content.model_copy(update={"sha256": "d" * 64})}
            )
            with self.assertRaises(JobFailure) as caught:
                store_application_event(conn, event(changed), config)
            self.assertEqual(caught.exception.code, "application_context_conflict")
